#!/usr/bin/env python3
"""Unit tests for generic ops-scripts/ci_watch.py (stdlib only, no network)."""

from __future__ import annotations

import datetime as dt
import fcntl
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"
os.environ["ORCA_CI_WATCH_PROVIDERS_DIR"] = "/nonexistent/orca-local-providers"

import ci_watch as cw  # noqa: E402

T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
REPO = "example/project"
SHA = "abcdef1234567890abcdef1234567890abcdef12"


def status_payload(
    *,
    mr_status="open",
    head_sha=SHA,
    conflict=False,
    checks=None,
    truncated=False,
    title="Demo MR",
):
    if checks is None:
        checks = [
            {
                "id": "1",
                "name": "unit-tests",
                "status": "completed",
                "conclusion": "success",
                "required": True,
                "details_url": "https://github.com/example/project/actions/runs/123/job/456",
                "description": "",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        ]
    return {
        "merge_request": {
            "status": mr_status,
            "head_sha": head_sha,
            "source_branch": "feature/demo",
            "url": f"https://github.com/{REPO}/pull/7",
            "title": title,
        },
        "conflict": conflict,
        "checks": checks,
        "truncated": truncated,
    }


def check(
    name="unit-tests",
    status="completed",
    conclusion="success",
    *,
    required=True,
    cid=None,
    details_url="",
):
    return {
        "id": cid or name,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "required": required,
        "details_url": details_url or "https://github.com/example/project/actions/runs/123/job/456",
        "description": "",
        "updated_at": "2026-01-01T00:00:00Z",
    }


class FakeProvider(cw.BaseProvider):
    def __init__(self, status_fn=None, probe_fn=None, log_fn=None):
        self.status_fn = status_fn or (lambda *a, **k: status_payload())
        self.probe_fn = probe_fn or (
            lambda *a, **k: {"state": "active", "status": "running", "detail": "", "url": ""}
        )
        self.log_fn = log_fn or (lambda *a, **k: {"log_tail": "failure detail", "url": "https://example.test/log"})
        self.status_calls = 0
        self.probe_calls = 0
        self.log_calls = 0

    def fetch_status(self, repo, mr, *, env, cmd_runner=cw.run_cmd_default):
        self.status_calls += 1
        return self.status_fn(repo, mr, env=env, cmd_runner=cmd_runner)

    def probe_check(self, repo, mr, chk, watched_sha, *, env, cmd_runner=cw.run_cmd_default):
        self.probe_calls += 1
        return self.probe_fn(repo, mr, chk, watched_sha, env=env, cmd_runner=cmd_runner)

    def fetch_log(self, repo, mr, chk, watched_sha, *, env, cmd_runner=cw.run_cmd_default):
        self.log_calls += 1
        return self.log_fn(repo, mr, chk, watched_sha, env=env, cmd_runner=cmd_runner)


class FakeRunner:
    def __init__(self, handler=None):
        self.calls = []
        self.bodies = []
        self.handler = handler
        self.orca_rc = 0
        self.orca_out = '{"ok": true}'
        self.orca_err = ""

    def __call__(self, cmd, timeout=60, env=None):
        self.calls.append(list(cmd))
        if "--body-file" in cmd:
            idx = cmd.index("--body-file") + 1
            self.bodies.append(Path(cmd[idx]).read_text(encoding="utf-8"))
        if self.handler is not None:
            res = self.handler(cmd, timeout, env)
            if res is not None:
                return res
        if "orchestration" in cmd:
            return self.orca_rc, self.orca_out, self.orca_err
        return 1, "", "unexpected command"


class CiWatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_file = os.path.join(self.tmp.name, "state", "ci-watch.json")
        self.env = {"ORCA_CLI_COMMAND": "orca", "HOME": self.tmp.name}

    def add(self, *, sha=SHA, mr="7", max_wait=5.0, stale=45.0, now=T0):
        return cw.add_watch(
            self.state_file,
            repo=REPO,
            mr=mr,
            sha=sha,
            item=12,
            bot="lead",
            max_wait_hours=max_wait,
            stale_minutes=stale,
            now=now,
        )

    def poll(self, provider, *, live=False, now=T0, runner=None):
        return cw.poll_watches(
            state_file=self.state_file,
            live=live,
            now=now,
            env=self.env,
            provider=provider,
            cmd_runner=runner or FakeRunner(),
        )

    def test_add_list_remove_and_validation(self):
        res = self.add()
        self.assertEqual(res["action"], "added")
        self.assertEqual(res["entry"]["key"], f"{REPO}#7")
        watches = cw.list_watches(self.state_file)
        self.assertEqual(len(watches), 1)
        self.assertEqual(watches[0]["sha"], SHA)

        res2 = cw.add_watch(
            self.state_file,
            repo=REPO,
            mr="7",
            sha="1234567890abcdef1234567890abcdef12345678",
            item=12,
            bot="bot:lead",
            now=T0 + dt.timedelta(minutes=1),
        )
        self.assertEqual(res2["action"], "replaced")
        self.assertEqual(res2["replaced_sha"], SHA)
        self.assertEqual(res2["entry"]["bot"], "lead")

        rm = cw.remove_watch(self.state_file, repo=REPO, mr="7")
        self.assertTrue(rm["removed"])
        self.assertEqual(cw.list_watches(self.state_file), [])
        rm2 = cw.remove_watch(self.state_file, repo=REPO, mr="7")
        self.assertFalse(rm2["removed"])

        with self.assertRaises(ValueError):
            cw.normalize_repo("noslash")
        with self.assertRaises(ValueError):
            cw.normalize_mr("abc")
        with self.assertRaises(ValueError):
            cw.normalize_sha("xyz")
        with self.assertRaises(ValueError):
            cw.normalize_bot_name(" ")

    def test_dry_run_ready_does_not_mutate_or_send(self):
        self.add()
        provider = FakeProvider()
        runner = FakeRunner()
        summary = self.poll(provider, live=False, runner=runner)
        self.assertEqual(summary["mode"], "dry-run")
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["would_wake"], 1)
        self.assertEqual(summary["woke"], 0)
        r = summary["results"][0]
        self.assertEqual(r["event"], "ci_passed_ready")
        self.assertTrue(r["remove"])
        self.assertFalse(r["woke_bot"])
        self.assertEqual(runner.calls, [])
        self.assertEqual(len(cw.list_watches(self.state_file)), 1)

    def test_live_ready_sends_handoff_and_removes(self):
        self.add()
        provider = FakeProvider()
        runner = FakeRunner()
        summary = self.poll(provider, live=True, runner=runner)
        r = summary["results"][0]
        self.assertEqual(r["event"], "ci_passed_ready")
        self.assertTrue(r["woke_bot"])
        self.assertTrue(r["remove"])
        self.assertEqual(cw.list_watches(self.state_file), [])
        self.assertEqual(len(runner.calls), 1)
        cmd = runner.calls[0]
        self.assertIn("orchestration", cmd)
        self.assertIn("bot:lead", cmd)
        self.assertIn("--chat", cmd)

    def test_send_failure_retains_watch_then_retries(self):
        self.add()
        provider = FakeProvider()
        bad = FakeRunner()
        bad.orca_rc = 1
        bad.orca_err = "transport down"
        summary = self.poll(provider, live=True, runner=bad)
        r = summary["results"][0]
        self.assertEqual(r["event"], "ci_passed_ready")
        self.assertFalse(r["woke_bot"])
        self.assertFalse(r["remove"])
        self.assertIn("send_handoff failed", r["error"])
        watches = cw.list_watches(self.state_file)
        self.assertEqual(len(watches), 1)
        self.assertIn("send_handoff failed", watches[0]["last_error"])

        good = FakeRunner()
        summary2 = self.poll(provider, live=True, runner=good)
        r2 = summary2["results"][0]
        self.assertTrue(r2["woke_bot"])
        self.assertTrue(r2["remove"])
        self.assertEqual(cw.list_watches(self.state_file), [])

    def test_transient_errors_alert_after_threshold_once(self):
        self.add()

        def boom(*a, **k):
            raise RuntimeError("provider unavailable")

        provider = FakeProvider(status_fn=boom)
        runner = FakeRunner()
        for i in range(1, 5):
            summary = self.poll(provider, live=True, runner=runner)
            r = summary["results"][0]
            self.assertEqual(r["event"], "transient_cli_error")
            self.assertFalse(r["would_wake"])
            self.assertEqual(r["error"], "provider unavailable")
        self.assertEqual(runner.calls, [])
        entry = cw.list_watches(self.state_file)[0]
        self.assertEqual(entry["consecutive_errors"], 4)

        summary5 = self.poll(provider, live=True, runner=runner)
        r5 = summary5["results"][0]
        self.assertEqual(r5["event"], "observer_cli_error")
        self.assertTrue(r5["would_wake"])
        self.assertTrue(r5["woke_bot"])
        self.assertEqual(len(runner.calls), 1)
        entry = cw.list_watches(self.state_file)[0]
        self.assertTrue(entry["error_alerted"])
        self.assertEqual(entry["consecutive_errors"], 5)

        summary6 = self.poll(provider, live=True, runner=runner)
        r6 = summary6["results"][0]
        self.assertEqual(r6["event"], "observer_cli_error")
        self.assertFalse(r6["would_wake"])
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(len(cw.list_watches(self.state_file)), 1)

        running_provider = FakeProvider(
            status_fn=lambda *a, **k: status_payload(checks=[check("unit-tests", "in_progress", "")])
        )
        recovered = self.poll(running_provider, live=True, runner=runner)
        rr = recovered["results"][0]
        self.assertEqual(rr["event"], "running_quiet")
        entry = cw.list_watches(self.state_file)[0]
        self.assertEqual(entry["consecutive_errors"], 0)
        self.assertFalse(entry["error_alerted"])

    def test_head_sha_changed_closed_and_conflict(self):
        cases = [
            (status_payload(head_sha="1111111111111111111111111111111111111111"), "head_sha_changed"),
            (status_payload(mr_status="merged"), "mr_closed_or_merged"),
            (status_payload(mr_status="closed"), "mr_closed_or_merged"),
            (status_payload(conflict=True), "conflict_detected"),
        ]
        for payload, expected in cases:
            with self.subTest(expected=expected, payload=payload):
                self.add()
                provider = FakeProvider(status_fn=lambda *a, _p=payload, **k: _p)
                summary = self.poll(provider, live=False)
                r = summary["results"][0]
                self.assertEqual(r["event"], expected)
                self.assertTrue(r["would_wake"])
                self.assertTrue(r["remove"])
                cw.remove_watch(self.state_file, repo=REPO, mr="7")

    def test_failed_required_enriches_log_and_removes(self):
        self.add()
        failed = check("unit-tests", "completed", "failure", details_url="https://example.test/job/1")
        provider = FakeProvider(
            status_fn=lambda *a, **k: status_payload(checks=[failed]),
            log_fn=lambda *a, **k: {"log_tail": "AssertionError: boom", "url": "https://example.test/log/1"},
        )
        runner = FakeRunner()
        summary = self.poll(provider, live=True, runner=runner)
        r = summary["results"][0]
        self.assertEqual(r["event"], "ci_failed")
        self.assertTrue(r["woke_bot"])
        self.assertTrue(r["remove"])
        self.assertEqual(provider.log_calls, 1)
        self.assertEqual(cw.list_watches(self.state_file), [])
        self.assertEqual(len(runner.calls), 1)
        sent_body = runner.bodies[0]
        self.assertIn("AssertionError: boom", sent_body)
        self.assertIn("unit-tests", sent_body)

    def test_required_false_ignored_and_ready_requires_known_conflict(self):
        optional_failed = check("optional-lint", "completed", "failure", required=False)
        provider = FakeProvider(status_fn=lambda *a, **k: status_payload(checks=[optional_failed, check("required-test")]))
        self.add()
        r = self.poll(provider, live=False)["results"][0]
        self.assertEqual(r["event"], "ci_passed_ready")

        cw.remove_watch(self.state_file, repo=REPO, mr="7")
        self.add()
        unknown_conflict = status_payload(checks=[check("required-test")])
        unknown_conflict["conflict"] = None
        provider2 = FakeProvider(status_fn=lambda *a, **k: unknown_conflict)
        r2 = self.poll(provider2, live=False)["results"][0]
        self.assertEqual(r2["event"], "running_quiet")

        cw.remove_watch(self.state_file, repo=REPO, mr="7")
        self.add()
        truncated = status_payload(checks=[check("required-test")], truncated=True)
        provider3 = FakeProvider(status_fn=lambda *a, **k: truncated)
        r3 = self.poll(provider3, live=False)["results"][0]
        self.assertEqual(r3["event"], "running_quiet")

    def test_running_quiet_changing_resets_stale_clock(self):
        self.add(stale=10.0)
        running = check("unit-tests", "in_progress", "")
        provider = FakeProvider(status_fn=lambda *a, **k: status_payload(checks=[running]))
        r1 = self.poll(provider, live=True, now=T0)["results"][0]
        self.assertEqual(r1["event"], "running_quiet")
        # After stale threshold but fingerprint changes -> clock resets, still quiet.
        running2 = check("unit-tests", "in_progress", "", details_url="https://example.test/job/2")
        running2["updated_at"] = "2026-01-01T00:10:00Z"
        provider2 = FakeProvider(status_fn=lambda *a, **k: status_payload(checks=[running2]))
        r2 = self.poll(provider2, live=True, now=T0 + dt.timedelta(minutes=11))["results"][0]
        self.assertEqual(r2["event"], "running_quiet")
        self.assertEqual(provider2.probe_calls, 0)
        entry = cw.list_watches(self.state_file)[0]
        self.assertEqual(entry["last_change_at"], cw.format_iso(T0 + dt.timedelta(minutes=11)))

    def test_stale_probe_terminal_active_and_unknown(self):
        running = check("unit-tests", "in_progress", "")
        self.add(stale=10.0)
        provider = FakeProvider(
            status_fn=lambda *a, **k: status_payload(checks=[running]),
            probe_fn=lambda *a, **k: {"state": "active", "status": "running", "detail": "", "url": ""},
        )
        r0 = self.poll(provider, live=True, now=T0)["results"][0]
        self.assertEqual(r0["event"], "running_quiet")
        r1 = self.poll(provider, live=True, now=T0 + dt.timedelta(minutes=11))["results"][0]
        self.assertEqual(r1["event"], "probe_active_quiet")
        self.assertFalse(r1["would_wake"])
        self.assertEqual(provider.probe_calls, 1)
        entry = cw.list_watches(self.state_file)[0]
        self.assertIn("active", entry["last_probe_summary"])

        provider_term = FakeProvider(
            status_fn=lambda *a, **k: status_payload(checks=[running]),
            probe_fn=lambda *a, **k: {"state": "terminal", "status": "failed", "detail": "job finished", "url": "https://example.test/run/1"},
        )
        r2 = self.poll(provider_term, live=True, now=T0 + dt.timedelta(minutes=12))["results"][0]
        self.assertEqual(r2["event"], "probe_terminal_mr_stale")
        self.assertTrue(r2["woke_bot"])
        self.assertTrue(r2["remove"])
        self.assertEqual(cw.list_watches(self.state_file), [])
        body_file = None
        # FakeRunner default handles orca; inspect via runner calls in separate live test below.

        # Unknown probe stays quiet.
        self.add(stale=10.0)
        provider_unknown = FakeProvider(
            status_fn=lambda *a, **k: status_payload(checks=[running]),
            probe_fn=lambda *a, **k: {"state": "unknown", "status": "unknown", "detail": "", "url": ""},
        )
        self.poll(provider_unknown, live=True, now=T0)
        r3 = self.poll(provider_unknown, live=True, now=T0 + dt.timedelta(minutes=11))["results"][0]
        self.assertEqual(r3["event"], "probe_unknown_quiet")
        self.assertFalse(r3["would_wake"])

    def test_timeout_removes(self):
        self.add(stale=10.0, max_wait=1.0)
        running = check("unit-tests", "in_progress", "")
        provider = FakeProvider(status_fn=lambda *a, **k: status_payload(checks=[running]))
        r = self.poll(provider, live=False, now=T0 + dt.timedelta(minutes=61))["results"][0]
        self.assertEqual(r["event"], "ci_watch_timeout")
        self.assertTrue(r["would_wake"])
        self.assertTrue(r["remove"])
        self.assertEqual(provider.probe_calls, 0)

    def test_concurrent_new_sha_not_clobbered(self):
        self.add(sha=SHA)
        new_sha = "2222222222222222222222222222222222222222"
        calls = {"n": 0}

        def mutate(*a, **k):
            calls["n"] += 1
            cw.add_watch(
                self.state_file,
                repo=REPO,
                mr="7",
                sha=new_sha,
                item=12,
                bot="lead",
                now=T0 + dt.timedelta(seconds=1),
            )
            return status_payload()

        provider = FakeProvider(status_fn=mutate)
        summary = self.poll(provider, live=True, now=T0 + dt.timedelta(seconds=2))
        self.assertEqual(calls["n"], 1)
        self.assertEqual(summary["results"][0]["event"], "ci_passed_ready")
        watches = cw.list_watches(self.state_file)
        self.assertEqual(len(watches), 1)
        self.assertEqual(watches[0]["sha"], new_sha)

    def test_cli_provider_status_probe_log(self):
        config = {
            "provider": "cli",
            "status_command": ["ci-cli", "mr", "status", "{repo}", "{mr}", "--json"],
            "status_path": "data",
            "probe_command": ["ci-cli", "check", "probe", "{repo}", "{check_id}", "--json"],
            "probe_path": "data",
            "log_command": ["ci-cli", "check", "log", "{repo}", "{check_id}"],
            "required_checks": ["unit-tests"],
        }
        provider = cw.CliProvider(config)

        def handler(cmd, timeout, env):
            if cmd[:3] == ["ci-cli", "mr", "status"]:
                payload = {"data": status_payload()}
                payload["data"]["checks"].append(check("optional", "completed", "failure", required=False))
                return 0, json.dumps(payload), ""
            if cmd[:3] == ["ci-cli", "check", "probe"]:
                return 0, json.dumps({"data": {"status": "succeeded", "detail": "done"}}), ""
            if cmd[:3] == ["ci-cli", "check", "log"]:
                return 0, "line one\nAssertionError: x\n", ""
            return 1, "", "unexpected"

        runner = FakeRunner(handler=handler)
        status = provider.fetch_status(REPO, "7", env=self.env, cmd_runner=runner)
        self.assertEqual(status["merge_request"]["head_sha"], SHA)
        self.assertEqual(len(status["checks"]), 2)
        self.assertFalse(status["checks"][1]["required"])
        self.assertEqual(runner.calls[0][0:3], ["ci-cli", "mr", "status"])

        probe = provider.probe_check(REPO, "7", status["checks"][0], SHA, env=self.env, cmd_runner=runner)
        self.assertEqual(probe["state"], "terminal")
        self.assertEqual(probe["status"], "succeeded")

        log_res = provider.fetch_log(REPO, "7", status["checks"][0], SHA, env=self.env, cmd_runner=runner)
        self.assertIn("AssertionError", log_res["log_tail"])

        with self.assertRaises(ValueError):
            cw.CliProvider({"provider": "cli"})

    def test_github_provider_normalization_probe_and_log(self):
        provider = cw.GitHubProvider({"required_checks": ["unit-tests"]})

        def handler(cmd, timeout, env):
            if cmd[:3] == ["gh", "pr", "view"]:
                payload = {
                    "number": 7,
                    "state": "OPEN",
                    "headRefOid": SHA,
                    "headRefName": "feature/demo",
                    "url": f"https://github.com/{REPO}/pull/7",
                    "title": "Demo PR",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [
                        {
                            "__typename": "CheckRun",
                            "databaseId": 101,
                            "name": "unit-tests",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                            "detailsUrl": "https://github.com/example/project/actions/runs/123/job/456",
                            "completedAt": "2026-01-01T00:00:00Z",
                        },
                        {
                            "__typename": "StatusContext",
                            "context": "optional-context",
                            "state": "PENDING",
                            "targetUrl": "https://example.test/status",
                        },
                    ],
                }
                return 0, json.dumps(payload), ""
            if cmd[:3] == ["gh", "run", "view"] and "--log-failed" in cmd:
                return 0, "test log line\n", ""
            if cmd[:3] == ["gh", "run", "view"]:
                return 0, json.dumps({"status": "completed", "conclusion": "success", "url": "https://example.test/run/123"}), ""
            return 1, "", "unexpected"

        runner = FakeRunner(handler=handler)
        status = provider.fetch_status(REPO, "7", env=self.env, cmd_runner=runner)
        self.assertEqual(status["merge_request"]["status"], "open")
        self.assertFalse(status["conflict"])
        self.assertEqual(status["checks"][0]["conclusion"], "success")
        self.assertTrue(status["checks"][0]["required"])
        self.assertEqual(status["checks"][1]["status"], "pending")
        self.assertFalse(status["checks"][1]["required"])

        probe = provider.probe_check(REPO, "7", status["checks"][0], SHA, env=self.env, cmd_runner=runner)
        self.assertEqual(probe["state"], "terminal")
        log_res = provider.fetch_log(REPO, "7", status["checks"][0], SHA, env=self.env, cmd_runner=runner)
        self.assertIn("test log line", log_res["log_tail"])

    def test_provider_config_loading_and_selection(self):
        cfg_path = os.path.join(self.tmp.name, "provider.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"provider": "cli", "status_command": ["ci-cli", "status"]}, fh)
        provider = cw.build_provider(None, cfg_path)
        self.assertIsInstance(provider, cw.CliProvider)
        provider2 = cw.build_provider("github", None)
        self.assertIsInstance(provider2, cw.GitHubProvider)
        with self.assertRaises(ValueError):
            cw.build_provider("unknown", None)

    def test_main_add_list_remove_and_default_dry_run(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cw.main([
                "--state-file", self.state_file,
                "add", "--repo", REPO, "--mr", "7", "--sha", SHA,
                "--item", "12", "--bot", "lead", "--json",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["action"], "added")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cw.main(["--state-file", self.state_file, "list", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["count"], 1)

        empty_state = os.path.join(self.tmp.name, "empty-state.json")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cw.main([
                "--state-file", empty_state,
                "--provider-config", json.dumps({"provider": "github"}),
                "poll", "--json",
            ])
        self.assertEqual(rc, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["mode"], "dry-run")
        self.assertEqual(summary["checked"], 0)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cw.main(["--state-file", self.state_file, "remove", "--repo", REPO, "--mr", "7", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["removed"])

    def test_main_poll_lock_held_returns_skipped(self):
        lock_file = os.path.join(self.tmp.name, "poll.lock")
        with open(lock_file, "a+", encoding="utf-8") as fp:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cw.main([
                    "--state-file", self.state_file,
                    "--lock-file", lock_file,
                    "--provider-config", json.dumps({"provider": "github"}),
                    "poll", "--json",
                ])
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["skipped"])
        self.assertEqual(data["reason"], "lock_held")


if __name__ == "__main__":
    unittest.main()
