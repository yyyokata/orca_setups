"""Lightweight mock-CLI smoke tests for apply-bot-baseline.sh (never touches real Orca)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "orca-multi-agent" / "apply-bot-baseline.sh"
OMIT = object()

MOCK_ORCA = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$MOCK_ORCA_LOG"
if [ "$*" = "bot list --json" ]; then
  cat "$MOCK_ORCA_BOTS"
  exit 0
fi
if [ "$*" = "automations list --json" ]; then
  cat "$MOCK_ORCA_AUTOS"
  exit 0
fi
if [ "$1 $2 $3" = "bot look-around set" ] && [ "$4" = "--bot" ] && [ "$6" = "--off" ]; then
  printf '{"ok":true,"id":"mock-look-around","result":{"bot":"%s","lookAround":false}}\\n' "$5"
  exit 0
fi
printf 'unexpected mock orca call: %s\\n' "$*" >&2
exit 64
"""


def envelope(command_id: str, result: dict) -> dict:
    return {"_meta": {"runtimeId": "mock-runtime"}, "id": command_id, "ok": True, "result": result}


BOTS = envelope(
    "mock-bot-list",
    {
        "bots": [
            {"id": "b1", "name": "bot-alpha", "agent": "planner", "paused": False, "linked": True, "specialty": None, "chats": {"count": 1, "home": True}},
            {"id": "b2", "name": "bot-beta", "agent": "lead", "paused": False, "linked": True, "specialty": None, "chats": {"count": 1, "home": True}},
        ],
        "unreachable": [],
    },
)


def automation(
    name: str,
    *,
    enabled: bool = True,
    model=OMIT,
    effort=OMIT,
    agent_setup: str = "default",
    once: bool = False,
    results_to: str = "none",
    runs_in: str = "new",
) -> dict:
    if agent_setup == "null":
        bot = {"agentSetup": None, "botId": "b1", "resultsTo": results_to, "runsIn": runs_in}
    else:
        launch: dict = {"options": {}}
        if model is not OMIT:
            launch["model"] = model
        if effort is not OMIT:
            launch["options"]["effort"] = effort
        bot = {"agentSetup": {"agent": "worker", "launch": launch}, "botId": "b1", "resultsTo": results_to, "runsIn": runs_in}
        if results_to == "chat":
            bot["chat"] = {"id": "chat-1"}
    return {
        "id": f"id-{name}",
        "name": name,
        "enabled": enabled,
        "once": {"by": 1767225600000} if once else None,
        "bot": bot,
    }


def automations(*items: dict) -> dict:
    return envelope("mock-automations-list", {"automations": list(items), "items": [], "orphanCount": 0})


class ApplyBotBaselineTest(unittest.TestCase):
    def run_script(self, args: list[str], bots_doc: dict, autos_doc: dict):
        with tempfile.TemporaryDirectory(prefix="apply-bot-baseline-") as tmp:
            tmpdir = Path(tmp)
            mock_orca = tmpdir / "orca"
            mock_orca.write_text(MOCK_ORCA, encoding="utf-8")
            mock_orca.chmod(mock_orca.stat().st_mode | stat.S_IXUSR)
            bots_path = tmpdir / "bots.json"
            autos_path = tmpdir / "automations.json"
            log_path = tmpdir / "invocations.log"
            bots_path.write_text(json.dumps(bots_doc), encoding="utf-8")
            autos_path.write_text(json.dumps(autos_doc), encoding="utf-8")
            env = os.environ.copy()
            env["PATH"] = f"{tmpdir}{os.pathsep}{env.get('PATH', '')}"
            env["MOCK_ORCA_LOG"] = str(log_path)
            env["MOCK_ORCA_BOTS"] = str(bots_path)
            env["MOCK_ORCA_AUTOS"] = str(autos_path)
            proc = subprocess.run(
                [str(SCRIPT), *args],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
            return proc, calls

    def test_default_and_explicit_dry_run_are_read_only(self):
        autos_doc = automations(automation("auto-ok", model="provider-primary/fast-model", effort="max"))
        baseline_out = None
        for args in ([], ["--dry-run"]):
            with self.subTest(args=args):
                proc, calls = self.run_script(args, BOTS, autos_doc)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("mode=dry-run", proc.stdout)
                self.assertIn("DRY-RUN bot=bot-alpha", proc.stdout)
                self.assertIn("DRY-RUN bot=bot-beta", proc.stdout)
                self.assertIn('orca bot look-around set --bot bot-alpha --off', proc.stdout)
                self.assertIn("bots total=2", proc.stdout)
                self.assertIn("automations enabled=1 warnings=0", proc.stdout)
                self.assertEqual(calls, ["bot list --json", "automations list --json"])
                if baseline_out is None:
                    baseline_out = proc.stdout
                else:
                    self.assertEqual(proc.stdout, baseline_out)

    def test_live_disables_every_bot_through_mock_cli(self):
        autos_doc = automations(automation("auto-ok", model="provider-primary/fast-model", effort="max"))
        proc, calls = self.run_script(["--live"], BOTS, autos_doc)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mode=live", proc.stdout)
        self.assertIn("LIVE bot=bot-alpha look-around=off", proc.stdout)
        self.assertIn("LIVE bot=bot-beta look-around=off", proc.stdout)
        self.assertNotIn("DRY-RUN", proc.stdout)
        self.assertEqual(
            calls,
            [
                "bot list --json",
                "bot look-around set --bot bot-alpha --off",
                "bot look-around set --bot bot-beta --off",
                "automations list --json",
            ],
        )

    def test_enabled_automation_warning_equivalence_classes(self):
        deepseek = "provider-primary/deepseek-demo-model"
        ok_model = "provider-primary/fast-model"
        cases = [
            (automation("auto-ok", model=ok_model, effort="max"), set()),
            (automation("auto-missing-model", model=OMIT, effort="max"), {"missing-model"}),
            (automation("auto-blank-model", model="   ", effort="max"), {"missing-model"}),
            (automation("auto-missing-effort", model=deepseek, effort=OMIT), {"missing-effort"}),
            (automation("auto-null-setup", agent_setup="null"), {"missing-model", "missing-effort"}),
            (automation("auto-deepseek-high", model=deepseek, effort="high"), {"deepseek-deprecated-effort"}),
            (automation("auto-deepseek-low", model=deepseek, effort="low"), {"deepseek-deprecated-effort"}),
            (automation("auto-deepseek-max", model=deepseek, effort="max"), set()),
            (automation("auto-other-high", model=ok_model, effort="high"), set()),
            (automation("auto-once-results-chat", model=ok_model, effort="max", once=True, results_to="chat"), {"once-chat-leak"}),
            (automation("auto-once-runs-chat", model=ok_model, effort="max", once=True, runs_in="chat"), {"once-chat-leak"}),
            (automation("auto-once-clean", model=ok_model, effort="max", once=True), set()),
            (automation("auto-once-disabled-chat", enabled=False, model=ok_model, effort="max", once=True, results_to="chat", runs_in="chat"), set()),
            (automation("auto-disabled-missing", enabled=False, model=OMIT, effort=OMIT), set()),
            (automation("auto-recurring-chat", model=ok_model, effort="max", results_to="chat", runs_in="chat"), set()),
        ]
        autos_doc = automations(*(item for item, _ in cases))
        proc, calls = self.run_script(["--dry-run"], BOTS, autos_doc)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, ["bot list --json", "automations list --json"])

        observed: dict[str, set[str]] = {}
        for line in proc.stdout.splitlines():
            match = re.match(r"^WARN rule=(\S+) automation=(\S+) id=(\S+) detail=(.*)$", line)
            if match:
                observed.setdefault(match.group(2), set()).add(match.group(1))
        expected = {item["name"]: rules for item, rules in cases if rules}
        self.assertEqual(observed, expected)

        expected_warnings = sum(len(rules) for _, rules in cases)
        self.assertEqual(expected_warnings, 9)
        enabled_count = sum(1 for item, _ in cases if item["enabled"])
        self.assertIn(f"automations enabled={enabled_count} warnings={expected_warnings}", proc.stdout)


if __name__ == "__main__":
    unittest.main()
