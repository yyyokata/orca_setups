#!/usr/bin/env python3
"""Offline stdlib tests for post_compact_pointer Bot sub-chat >= 80 calls convergence."""

from __future__ import annotations

import builtins
import contextlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _first_existing(*candidates: Path) -> Path:
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


HOOK = _first_existing(
    ROOT / "post_compact_pointer.py",
    Path.home() / ".claude" / "hooks" / "post_compact_pointer.py",
)
VENDOR_HANDOFF = _first_existing(
    ROOT / "vendor" / "extract_handoff_card.py",
    ROOT.parent / "ops-scripts" / "extract_handoff_card.py",
    Path.home() / ".orca" / "bots" / "shared-rules" / "extract_handoff_card.py",
)
_NO_ID = object()


def load_module(name: str):
    spec = importlib.util.spec_from_file_location(name, str(HOOK))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def call_main_inproc(mod, payload) -> dict:
    old_in, old_out = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(json.dumps(payload, ensure_ascii=False))
    sys.stdout = io.StringIO()
    try:
        rc = mod.main()
        raw = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = old_in, old_out
    if rc != 0:
        raise AssertionError(f"main rc={rc}")
    return json.loads(raw) if raw.strip() else {}


def asst_line(mid=_NO_ID):
    obj = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}}
    if mid is not _NO_ID:
        obj["message"]["id"] = mid
    return obj


def compact_line():
    return {"type": "system", "subtype": "compact_boundary", "content": "compacted"}


def write_lines(path: Path, lines):
    with open(path, "w", encoding="utf-8") as fh:
        for ln in lines:
            fh.write((ln if isinstance(ln, str) else json.dumps(ln, ensure_ascii=False)) + "\n")


def unique_calls(path: Path, count: int, prefix="m"):
    write_lines(path, [asst_line(f"{prefix}{i}") for i in range(count)])


class PcpCallsTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="item445_pcp_calls_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.cards = self.dir / "cards"
        self.cards.mkdir()
        self.tel = self.dir / "telemetry.jsonl"
        self.home = self.dir / "home"
        self.home.mkdir()
        self._mod_seq = 0

    def fresh_mod(self):
        self._mod_seq += 1
        mod = load_module(f"pcp_calls_under_test_{self._mod_seq}")
        mod.WORKER_CARD_DIR = str(self.cards)
        mod.HANDOFF_SCRIPT = str(VENDOR_HANDOFF)
        mod._IDENTITY_CACHE.clear()
        return mod

    def base_env(self, **extra):
        env = {
            "HOME": str(self.home),
            "ORCA_ROOT": str(self.dir / "orca_root"),
            "ORCA_AGENT_SESSION_ID": "",
            "ORCA_AGENT_SESSION_DB": "",
            "OPS_TELEMETRY_PATH": str(self.tel),
        }
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def make_bot_sandbox(self, sid: str, conversation_name: str = "子对话", bot_json: bool = True):
        root = self.dir / "orca_root"
        bot_dir = root / "bots" / "bot-4"
        (bot_dir / "memory").mkdir(parents=True, exist_ok=True)
        if bot_json:
            (bot_dir / "bot.json").write_text('{"name":"bot-4"}\n', encoding="utf-8")
        db = root / "agent-session-domain.db"
        con = sqlite3.connect(db)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS agent_session_records (session_id TEXT, record_json TEXT)")
            con.execute("DELETE FROM agent_session_records WHERE session_id = ?", (sid,))
            con.execute(
                "INSERT INTO agent_session_records VALUES (?, ?)",
                (sid, json.dumps({"conversationName": conversation_name, "launchDirectory": str(bot_dir)})),
            )
            con.commit()
        finally:
            con.close()
        return bot_dir, db

    def test_env_override_table_valid_and_invalid(self):
        cases = [
            (None, 80),
            ("", 80),
            ("abc", 80),
            ("12x", 80),
            ("0", 80),
            ("-5", 80),
            ("   ", 80),
            ("5", 5),
            ("80", 80),
            ("160", 160),
        ]
        old = os.environ.pop("ORCA_SUBCHAT_CALLS_MIN", None)
        try:
            for raw, expected in cases:
                with self.subTest(raw=raw):
                    if raw is not None:
                        os.environ["ORCA_SUBCHAT_CALLS_MIN"] = raw
                    mod = load_module(f"pcp_env_{self._mod_seq}_{expected}_{raw!r}")
                    self._mod_seq += 1
                    self.assertEqual(mod.SUBCHAT_CALLS_MIN, expected)
        finally:
            os.environ.pop("ORCA_SUBCHAT_CALLS_MIN", None)
            if old is not None:
                os.environ["ORCA_SUBCHAT_CALLS_MIN"] = old

    def test_env_override_changes_bot_trigger_threshold(self):
        transcript = self.dir / "override.jsonl"
        unique_calls(transcript, 5)
        bot_dir, _ = self.make_bot_sandbox("sid-override")
        with mock.patch.dict(os.environ, self.base_env(ORCA_SUBCHAT_CALLS_MIN="5"), clear=True):
            mod = self.fresh_mod()
            size, compacts, calls = mod._transcript_stats(str(transcript))
            self.assertEqual((compacts, calls), (0, 5))
            msg, detail = mod._build_message(
                event="UserPromptSubmit", is_home=False, transcript_path=str(transcript),
                size_bytes=size, compacts=compacts, calls=calls, bot_dir=str(bot_dir),
            )
            self.assertIn("实测 5 轮", msg)
            self.assertIn(">=5 轮", msg)
            self.assertTrue(detail.startswith("worker_converge:"))
            self.assertTrue(detail.endswith(":m5"))

            transcript4 = self.dir / "override4.jsonl"
            unique_calls(transcript4, 4)
            mod2 = self.fresh_mod()
            mod2.SUBCHAT_CALLS_MIN = 5
            size4, compacts4, calls4 = mod2._transcript_stats(str(transcript4))
            msg4, detail4 = mod2._build_message(
                event="UserPromptSubmit", is_home=False, transcript_path=str(transcript4),
                size_bytes=size4, compacts=compacts4, calls=calls4, bot_dir=str(bot_dir),
            )
            self.assertEqual((msg4, detail4), (None, ""))

    def test_transcript_stats_calls_dedup_no_id_compacts_table_and_cache_equivalence(self):
        cases = [
            ("empty", [], 0, 0),
            ("unique80", [asst_line(f"u{i}") for i in range(80)], 0, 80),
            ("dedup_by_message_id", [asst_line(f"d{i}") for i in range(80) for _ in range(3)], 0, 80),
            (
                "no_id_each_counts",
                [asst_line() for _ in range(10)]
                + [{"type": "assistant", "message": {}} for _ in range(5)]
                + [{"type": "assistant", "message": "oops"} for _ in range(4)]
                + [{"type": "assistant"}]
                + [asst_line("x1"), asst_line("x2")],
                0,
                22,
            ),
            (
                "mixed_dedup_and_idless",
                [asst_line(f"m{i}") for i in range(5) for _ in range(2)] + [asst_line() for _ in range(7)],
                0,
                12,
            ),
            (
                "non_assistant_and_text_markers_ignored",
                [
                    {"type": "user", "message": {"role": "user", "content": "assistant type compact_boundary"}},
                    {"type": "user-extra", "message": {"id": "u1"}},
                    asst_line("real1"),
                ],
                0,
                1,
            ),
            (
                "compact_boundaries",
                [compact_line(), asst_line("c1"), compact_line()] + [asst_line(f"c{i}") for i in range(2, 5)],
                2,
                4,
            ),
            (
                "malformed_and_blank",
                [
                    'not json "assistant" "type" "compact_boundary" "subtype"',
                    "",
                    asst_line("k1"),
                    "null",
                    asst_line("k2"),
                    "[]",
                    asst_line("k3"),
                ],
                0,
                3,
            ),
        ]
        for name, lines, want_compacts, want_calls in cases:
            with self.subTest(case=name):
                path = self.dir / f"stats_{name}.jsonl"
                write_lines(path, lines)
                mod = self.fresh_mod()
                with mock.patch.dict(os.environ, self.base_env(), clear=True):
                    size, compacts, calls = mod._transcript_stats(str(path))
                self.assertEqual(size, path.stat().st_size)
                self.assertEqual((compacts, calls), (want_compacts, want_calls))

                # Hot cache hit returns the same tuple and does not open the transcript.
                opened = []
                real_open = builtins.open

                def spy_open(file, *a, **kw):
                    try:
                        p = os.path.abspath(os.fspath(file))
                    except TypeError:
                        p = ""
                    if p == str(path):
                        opened.append(p)
                    return real_open(file, *a, **kw)

                with mock.patch.dict(os.environ, self.base_env(), clear=True):
                    with mock.patch("builtins.open", new=spy_open):
                        hot = mod._transcript_stats(str(path))
                self.assertEqual(hot, (size, want_compacts, want_calls))
                self.assertEqual(opened, [])

    def test_old_cache_missing_c_rescans_once_and_writes_back(self):
        path = self.dir / "oldcache.jsonl"
        write_lines(path, [asst_line(f"o{i}") for i in range(7)] + [compact_line()] + [asst_line() for _ in range(2)])
        st = path.stat()
        mod = self.fresh_mod()
        key = re.sub(r"[^a-zA-Z0-9_-]", "", os.path.basename(str(path)))[:48] or "x"
        cache_path = self.cards / f".pcp_compact_{key}.json"
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump({"p": str(path), "sz": st.st_size, "mt": st.st_mtime_ns, "n": 1}, fh)
        opened = []
        real_open = builtins.open

        def spy_open(file, *a, **kw):
            try:
                p = os.path.abspath(os.fspath(file))
            except TypeError:
                p = ""
            if p == str(path):
                opened.append(p)
            return real_open(file, *a, **kw)

        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            with mock.patch("builtins.open", new=spy_open):
                got = mod._transcript_stats(str(path))
        self.assertEqual(got, (st.st_size, 1, 9))
        self.assertEqual(len(opened), 1)
        with open(cache_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual((saved["p"], saved["sz"], saved["mt"], saved["n"], saved["c"]), (str(path), st.st_size, st.st_mtime_ns, 1, 9))

        opened.clear()
        t0 = time.perf_counter()
        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            with mock.patch("builtins.open", new=spy_open):
                hot = mod._transcript_stats(str(path))
        elapsed = time.perf_counter() - t0
        self.assertEqual(hot, (st.st_size, 1, 9))
        self.assertEqual(opened, [])
        self.assertLess(elapsed, 0.05)

        # A present c=0 key is a valid cache hit (oldschema check is key presence, not truthiness).
        zero_cache = dict(saved, c=0)
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump({k: zero_cache[k] for k in ("p", "sz", "mt", "n", "c")}, fh)
        opened.clear()
        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            with mock.patch("builtins.open", new=spy_open):
                got_zero = mod._transcript_stats(str(path))
        self.assertEqual(got_zero, (st.st_size, 1, 0))
        self.assertEqual(opened, [])

    def test_cache_hit_and_skip_scan_hot_path_under_50ms(self):
        path = self.dir / "big_hot.jsonl"
        with open(path, "w", encoding="utf-8") as fh:
            for i in range(100):
                fh.write(json.dumps(asst_line(f"big{i}"), ensure_ascii=False) + "\n")
            fh.write("x" * (5 * 1024 * 1024) + "\n")
        self.assertGreaterEqual(path.stat().st_size, 5 * 1024 * 1024)
        mod = self.fresh_mod()
        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            cold = mod._transcript_stats(str(path))
        self.assertEqual((cold[1], cold[2]), (0, 100))

        opened = []
        real_open = builtins.open

        def spy_open(file, *a, **kw):
            try:
                p = os.path.abspath(os.fspath(file))
            except TypeError:
                p = ""
            if p == str(path):
                opened.append(p)
            return real_open(file, *a, **kw)

        times = []
        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            with mock.patch("builtins.open", new=spy_open):
                for _ in range(5):
                    t0 = time.perf_counter()
                    hot = mod._transcript_stats(str(path))
                    times.append(time.perf_counter() - t0)
                    self.assertEqual(hot, cold)
        self.assertEqual(opened, [])
        self.assertLess(min(times), 0.05)

        # Fresh >=5MB transcript under UserPromptSubmit skip_scan_above: no scan, no open, <50ms.
        skip_path = self.dir / "big_skip.jsonl"
        with open(skip_path, "w", encoding="utf-8") as fh:
            for i in range(100):
                fh.write(json.dumps(asst_line(f"skip{i}"), ensure_ascii=False) + "\n")
            fh.write("y" * (5 * 1024 * 1024) + "\n")
        opened.clear()
        mod2 = self.fresh_mod()
        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            with mock.patch("builtins.open", new=spy_open):
                t0 = time.perf_counter()
                got_skip = mod2._transcript_stats(str(skip_path), skip_scan_above=5 * 1024 * 1024)
                skip_elapsed = time.perf_counter() - t0
        self.assertEqual(got_skip, (skip_path.stat().st_size, 0, 0))
        self.assertEqual(opened, [])
        self.assertLess(skip_elapsed, 0.05)

    def test_bot79_no_trigger_bot80_triggers_card_with_rounds(self):
        sid = "sub80test-0000-4000-8000-000000000080"
        bot_dir, db = self.make_bot_sandbox(sid)
        card_path = bot_dir / "memory" / "handoff-cards" / f"subchat-{sid[:8].lower()}.md"
        t79 = self.dir / "bot79.jsonl"
        unique_calls(t79, 79)
        mod = self.fresh_mod()
        env = self.base_env(ORCA_AGENT_SESSION_ID=sid, ORCA_AGENT_SESSION_DB=db)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(mod._transcript_stats(str(t79))[2], 79)
            out79 = call_main_inproc(
                mod,
                {"hook_event_name": "UserPromptSubmit", "transcript_path": str(t79), "prompt": "继续"},
            )
        self.assertEqual(out79, {})
        self.assertFalse(card_path.exists())

        t80 = self.dir / "bot80.jsonl"
        unique_calls(t80, 80)
        mod2 = self.fresh_mod()
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(mod2._transcript_stats(str(t80))[2], 80)
            out80 = call_main_inproc(
                mod2,
                {"hook_event_name": "UserPromptSubmit", "transcript_path": str(t80), "prompt": "继续"},
            )
            msg, detail = mod2._build_message(
                event="UserPromptSubmit", is_home=False, transcript_path=str(t80),
                size_bytes=t80.stat().st_size, compacts=0, calls=80, bot_dir=str(bot_dir),
            )
        self.assertNotEqual(out80, {})
        ctx = out80["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[子对话轻量换新指令]", ctx)
        self.assertIn("实测 80 轮", ctx)
        self.assertIn(">=80 轮", ctx)
        self.assertIn("严禁自关", ctx)
        self.assertIn(str(card_path), ctx)
        self.assertTrue(card_path.is_file())
        card_text = card_path.read_text(encoding="utf-8")
        self.assertTrue(card_text.startswith(f"<!-- jsonl:{t80} | sz:"))
        self.assertIn("实测 80 轮", msg)
        self.assertTrue(detail.startswith("worker_converge:"))
        self.assertIn(":c0:m80", detail)

    def test_repo_worker_120_no_trigger(self):
        transcript = self.dir / "repo120.jsonl"
        unique_calls(transcript, 120)
        mod = self.fresh_mod()
        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            self.assertEqual(mod._transcript_stats(str(transcript))[2], 120)
            out = call_main_inproc(
                mod,
                {"hook_event_name": "UserPromptSubmit", "transcript_path": str(transcript), "prompt": "工作"},
            )
            msg, detail = mod._build_message(
                event="UserPromptSubmit", is_home=False, transcript_path=str(transcript),
                size_bytes=transcript.stat().st_size, compacts=0, calls=120, bot_dir="",
            )
        self.assertEqual(out, {})
        self.assertEqual((msg, detail), (None, ""))
        self.assertEqual([p.name for p in self.cards.iterdir() if p.name.startswith("handoff")], [])
        self.assertFalse((self.dir / "orca_root" / "bots").exists())

    def test_home_120_no_trigger(self):
        sid = "home120test-0000-4000-8000-000000000120"
        bot_dir, db = self.make_bot_sandbox(sid, conversation_name="Home")
        transcript = self.dir / "home120.jsonl"
        unique_calls(transcript, 120)
        mod = self.fresh_mod()
        env = self.base_env(ORCA_AGENT_SESSION_ID=sid, ORCA_AGENT_SESSION_DB=db)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(mod._transcript_stats(str(transcript))[2], 120)
            out = call_main_inproc(
                mod,
                {"hook_event_name": "UserPromptSubmit", "transcript_path": str(transcript), "prompt": "Owner 消息"},
            )
            msg, detail = mod._build_message(
                event="UserPromptSubmit", is_home=True, transcript_path=str(transcript),
                size_bytes=transcript.stat().st_size, compacts=0, calls=120, bot_dir=str(bot_dir),
            )
        self.assertEqual(out, {})
        self.assertEqual((msg, detail), (None, ""))
        self.assertFalse((bot_dir / "memory" / "handoff-cards").exists())
        self.assertEqual([p.name for p in self.cards.iterdir() if p.name.startswith("handoff")], [])

    def test_owner_160_strong_hint_and_last_home_tail_unchanged(self):
        sid = "sub160owner-0000-4000-8000-000000000160"
        bot_dir, db = self.make_bot_sandbox(sid)
        tail = bot_dir / "memory" / "last-home-tail.md"
        tail_src = "<!-- old_jsonl: /tmp/old-home-xyz.jsonl | ts: 2026-12-30T00:00:00Z -->\nOwner: 上一轮问题\nBot: 上一轮回答\n"
        tail.write_text(tail_src, encoding="utf-8")
        consumed = bot_dir / "memory" / "last-home-tail.consumed.md"
        transcript = self.dir / "bot160.jsonl"
        unique_calls(transcript, 160)
        mod = self.fresh_mod()
        env = self.base_env(ORCA_AGENT_SESSION_ID=sid, ORCA_AGENT_SESSION_DB=db)
        with mock.patch.dict(os.environ, env, clear=True):
            out = call_main_inproc(
                mod,
                {"hook_event_name": "UserPromptSubmit", "transcript_path": str(transcript), "prompt": "Owner 追问"},
            )
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("实测 160 轮", ctx)
        self.assertIn("强烈建议新开子对话衔接", ctx)
        self.assertIn("严禁自关", ctx)
        self.assertEqual(tail.read_text(encoding="utf-8"), tail_src)
        self.assertFalse(consumed.exists())

        boundary_cases = [
            (80, 1024, False),
            (159, 1024, False),
            (160, 1024, True),
            (80, 2 * mod.WORKER_SIZE_BYTES, True),
            (0, 2 * mod.WORKER_SIZE_BYTES, True),
        ]
        for calls, size_bytes, want_strong in boundary_cases:
            with self.subTest(calls=calls, size_bytes=size_bytes):
                mod2 = self.fresh_mod()
                msg, detail = mod2._build_message(
                    event="UserPromptSubmit", is_home=False, transcript_path=str(transcript),
                    size_bytes=size_bytes, compacts=0, calls=calls, bot_dir=str(bot_dir),
                )
                self.assertIsNotNone(msg)
                self.assertIn(f"实测 {calls} 轮", msg)
                self.assertIn("严禁自关", msg)
                self.assertEqual("强烈建议新开子对话衔接" in msg, want_strong)
                self.assertTrue(detail.endswith(f":m{calls}"))

    def test_fail_open_invalid_payloads(self):
        mod = self.fresh_mod()
        old_in, old_out = sys.stdin, sys.stdout
        try:
            for raw in ("", "not-json", "[]"):
                sys.stdin = io.StringIO(raw)
                sys.stdout = io.StringIO()
                self.assertEqual(mod.main(), 0)
                self.assertEqual(sys.stdout.getvalue().strip(), "{}")
        finally:
            sys.stdin, sys.stdout = old_in, old_out

        with mock.patch.dict(os.environ, self.base_env(), clear=True):
            out = call_main_inproc(
                mod,
                {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.dir / "missing.jsonl"), "prompt": "x"},
            )
        self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main()
