#!/usr/bin/env python3
"""Item 460 P0 tests for cron_canary_gate alert routing (default --chat new)."""

from __future__ import annotations

import datetime as dt
import inspect
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

_OLD_PROFILE = os.environ.get("ORCA_LOCAL_PROFILE")
os.environ["ORCA_LOCAL_PROFILE"] = "/dev/null"
import cron_canary_gate as gate  # noqa: E402
if _OLD_PROFILE is None:
    os.environ.pop("ORCA_LOCAL_PROFILE", None)
else:
    os.environ["ORCA_LOCAL_PROFILE"] = _OLD_PROFILE


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], int, dict | None]] = []

    def __call__(self, cmd: list[str], timeout: int = 90, env: dict | None = None):
        self.calls.append((list(cmd), timeout, env))
        if any("calibrate_canary.py" in str(part) for part in cmd):
            return 1, "", "calibrate unavailable (unit test)"
        return 0, json.dumps({"ok": True, "result": {"messageId": "msg_item460_test"}}), ""


class TestCronCanaryGateNewChat(unittest.TestCase):
    def test_send_handoff_default_is_new_chat(self):
        param = inspect.signature(gate.send_handoff).parameters["new_chat"]
        self.assertIs(param.default, True)
        runner = FakeRunner()
        ok, detail = gate.send_handoff(
            "/fake/orca",
            "bot:测试员",
            "4h 灰度校正 / A1 熔断命中红线告警",
            "alert body",
            env={"PATH": "/usr/bin:/bin"},
            cmd_runner=runner,
        )
        self.assertTrue(ok, detail)
        self.assertIn("messageId=msg_item460_test", detail)
        cmd, timeout, env = runner.calls[0]
        self.assertEqual(cmd[1:3], ["orchestration", "send"])
        self.assertEqual(cmd[3:5], ["--from", "orca:background-tasks"])
        self.assertEqual(cmd[5:7], ["--to", "bot:测试员"])
        self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")
        self.assertEqual(cmd[cmd.index("--chat") + 1], "new")
        self.assertNotIn("orca_session_id:", " ".join(cmd))
        self.assertNotIn("home", " ".join(cmd).lower())
        self.assertEqual(timeout, 30)
        self.assertEqual(env, {"PATH": "/usr/bin:/bin"})
        body_file = cmd[cmd.index("--body-file") + 1]
        self.assertFalse(os.path.exists(body_file))

    def test_send_handoff_explicit_false_keeps_legacy_flag_off(self):
        runner = FakeRunner()
        ok, _ = gate.send_handoff(
            "/fake/orca", "bot:测试员", "subj", "body",
            new_chat=False, env={}, cmd_runner=runner,
        )
        self.assertTrue(ok)
        cmd = runner.calls[0][0]
        self.assertNotIn("--chat", cmd)
        self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")

    def test_live_alert_path_sends_to_new_chat_not_home(self):
        with tempfile.TemporaryDirectory(prefix="item460_canary_") as td:
            state_path = os.path.join(td, "state.json")
            env = {"ORCA_CLI_COMMAND": "/fake/orca", "PATH": "/usr/bin:/bin"}
            runner = FakeRunner()
            fixed_now = dt.datetime(2026, 12, 31, 12, 0, 0, tzinfo=gate.CST)
            old_obs = gate.OBS_END_CST
            gate.OBS_END_CST = dt.datetime(2020, 1, 1, 0, 0, 0, tzinfo=gate.CST)
            try:
                with mock.patch.dict(os.environ, {"ORCA_CANARY_GATE_STATE": state_path}, clear=False), \
                        mock.patch.object(gate, "evaluate_a1_breaker", return_value={}):
                    summary = gate.execute_canary_gate(
                        live=True, now_cst=fixed_now, env=env, cmd_runner=runner,
                    )
            finally:
                gate.OBS_END_CST = old_obs
            self.assertEqual(summary.get("mode"), "live")
            self.assertTrue(summary.get("canaryAlertSent"), summary)
            self.assertTrue(summary.get("pendingTriggers"))
            send_calls = [c for c, _, _ in runner.calls if c[1:3] == ["orchestration", "send"]]
            self.assertEqual(len(send_calls), 1)
            cmd = send_calls[0]
            self.assertEqual(cmd[cmd.index("--to") + 1], gate.UTILITY_ADDR)
            self.assertEqual(cmd[cmd.index("--to") + 1], "bot:utility")
            self.assertEqual(cmd[cmd.index("--chat") + 1], "new")
            self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")
            self.assertNotIn("orca_session_id:", " ".join(cmd))
            self.assertNotIn("home", " ".join(cmd).lower())
            self.assertIn("[cron-canary-gate]", cmd[cmd.index("--subject") + 1])
            self.assertTrue(os.path.isfile(state_path))


if __name__ == "__main__":
    unittest.main()
