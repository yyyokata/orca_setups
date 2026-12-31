#!/usr/bin/env python3
"""Item 460 A2 smoke: real hook stdin checks + targeted regression suites.

Usage: python3 ops-scripts/tests/smoke_item460.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "claude-hooks" / "pre_bash_guard.py"
TESTS = ROOT / "claude-hooks" / "tests" / "test_hooks.py"


def run_checked(label: str, argv: list[str], cwd: Path, env: dict | None = None) -> str:
    proc = subprocess.run(
        argv, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, timeout=180,
    )
    if proc.returncode != 0:
        print(proc.stdout[-8000:])
        raise SystemExit(f"SMOKE_FAIL {label} rc={proc.returncode}")
    print(f"[smoke] {label}: PASS")
    return proc.stdout


def run_hook(cmd: str, env: dict) -> tuple[dict, str, int]:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "session_id": "smoke_item460_session",
        "cwd": str(ROOT),
    }
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload, ensure_ascii=False),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
        env=env,
    )
    out = proc.stdout.strip()
    obj = json.loads(out) if out else {}
    return obj, proc.stderr, proc.returncode


def denied(obj: dict) -> bool:
    hso = obj.get("hookSpecificOutput") or {}
    return hso.get("permissionDecision") == "deny" or obj.get("decision") == "block"


def shadow_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    recs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            if rec.get("action") == "shadow_hit":
                recs.append(rec)
    return recs


def check_hook_e2e(td: Path) -> None:
    tel = td / "ops_telemetry.jsonl"
    state = td / "home_shadow_state.json"
    env = os.environ.copy()
    for key in ("PYTEST_CURRENT_TEST", "UNITTEST", "ORCA_TEST_MODE", "ORCA_TELEMETRY_DISABLE"):
        env.pop(key, None)
    env.update({
        "HOME": str(td),
        "OPS_TELEMETRY_PATH": str(tel),
        "ORCA_HOME_SHADOW_STATE": str(state),
        "ORCA_AGENT_SESSION_ID": "smoke_item460_session",
    })

    cases = [
        ("bare_bot_to_shadow", "orca orchestration send --to bot:Planner --type handoff --subject s --body b"),
        ("direct_prod_edit_shadow", "cp /tmp/x.py ~/.claude/hooks/probe_never_executed.py"),
        ("direct_prod_edit_shadow", "echo 'x=1' >~/.claude/hooks/probe_never_executed.py"),
        ("direct_prod_edit_shadow", "cat >~/.claude/hooks/probe_never_executed.py <<'EOF'\nprint(1)\nEOF"),
        ("direct_prod_edit_shadow", "printf x 1>~/.orca/bots/bot-4/scripts/probe_never_executed.py"),
        ("direct_prod_edit_shadow", "cp /tmp/x.py ~/.claude/hooks/probe_never_executed.py 2>/dev/null"),
        ("direct_prod_edit_shadow", "rm </dev/null ~/.claude/hooks/probe_never_executed.py"),
    ]
    for rule, cmd in cases:
        tel.unlink(missing_ok=True)
        obj, err, rc = run_hook(cmd, env)
        assert rc == 0, (rule, rc, err)
        assert not denied(obj), (rule, obj)
        lines = [ln for ln in err.splitlines() if ln.strip()]
        assert len(lines) == 1 and f"rule={rule}" in lines[0] and "mode=SHADOW" in lines[0], (rule, err)
        recs = shadow_records(tel)
        assert [r.get("rule") for r in recs] == [rule], (rule, recs)
        assert recs[0].get("mode") == "SHADOW", recs

    tel.unlink(missing_ok=True)
    obj, err, rc = run_hook(
        "orca orchestration send --to bot:Planner --chat new --type handoff --subject s --body b", env)
    assert rc == 0 and not denied(obj) and err == "", (obj, err)
    assert shadow_records(tel) == []

    tel.unlink(missing_ok=True)
    obj, err, rc = run_hook(
        "python3 ~/.orca/bots/bot-4/scripts/deploy_script.py --tag item460 /tmp/x.py ~/.claude/hooks/foo.py",
        env)
    assert rc == 0 and err == "", (obj, err)
    assert shadow_records(tel) == []

    tel.unlink(missing_ok=True)
    obj, err, rc = run_hook("ls -la ~/.claude/hooks/", env)
    assert rc == 0 and not denied(obj) and err == "", (obj, err)
    assert [r for r in shadow_records(tel) if r.get("rule") == "direct_prod_edit_shadow"] == []

    tel.unlink(missing_ok=True)
    state.unlink(missing_ok=True)
    reply = "orca orchestration reply --id msg_smoke_item460 --body ok"
    obj1, err1, rc1 = run_hook(reply, env)
    assert rc1 == 0 and not denied(obj1) and err1 == "", (obj1, err1)
    assert shadow_records(tel) == []
    obj2, err2, rc2 = run_hook(reply, env)
    assert rc2 == 0 and not denied(obj2), (obj2, err2)
    lines = [ln for ln in err2.splitlines() if ln.strip()]
    assert len(lines) == 1 and "rule=dup_reply_msgid_shadow" in lines[0], err2
    assert [r.get("rule") for r in shadow_records(tel)] == ["dup_reply_msgid_shadow"]

    tel.unlink(missing_ok=True)
    objd, _errd, rcd = run_hook(
        "cli-tool review-bot native-security result update --id 501 --status confirmed", env)
    assert rcd == 0 and denied(objd), objd
    print("[smoke] real stdin hook e2e: PASS")


def check_tests() -> None:
    run_checked(
        "unit test_ci_watch",
        [sys.executable, "-m", "unittest", "ops-scripts/tests/test_ci_watch.py"],
        ROOT,
    )
    run_checked(
        "unit test_cron_canary_gate",
        [sys.executable, "-m", "unittest", "ops-scripts/tests/test_cron_canary_gate.py"],
        ROOT,
    )
    code = (
        "import importlib.util, sys, unittest\n"
        "spec = importlib.util.spec_from_file_location('item460_hooks_smoke', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "suite = unittest.TestLoader().loadTestsFromTestCase(mod.TestHomeShadowGates)\n"
        "res = unittest.TextTestRunner(verbosity=1).run(suite)\n"
        "sys.exit(0 if res.wasSuccessful() else 1)\n"
    )
    run_checked("unit TestHomeShadowGates", [sys.executable, "-c", code, str(TESTS)], ROOT)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="item460_smoke_") as tmp:
        check_hook_e2e(Path(tmp))
    check_tests()
    print("SMOKE_OK item460 hook_shadow=pass ci_watch=pass cron_canary_gate=pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
