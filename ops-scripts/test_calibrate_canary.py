#!/usr/bin/env python3
"""Table-driven end-to-end checks for calibrate_canary.py (stdlib only)."""

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("calibrate_canary.py")

# Read-only copy of downstream cron_canary_gate.py MODEL_LINE_RE.
MODEL_LINE_RE = re.compile(
    r"^-\s+(?P<model>\S+)\s+\[(?P<effort>[^\]]+)\]:\s+calls=(?P<calls>\d+)\s+err=(?P<err>\d+)\s+"
    r"sess=(?P<sess>\d+)\s+hit=(?P<hit>[0-9.]+)%\s+ttft_p50=(?P<ttft>[0-9.]+)s"
)
STRICT_LINE_RE = re.compile(
    r"^-\s+(?P<model>\S+)\s+\[(?P<effort>[^\]]+)\]:\s+calls=(?P<calls>\d+)\s+err=(?P<err>\d+)\s+"
    r"sess=(?P<sess>\d+)\s+hit=(?P<hit>[0-9.]+)%\s+ttft_p50=(?P<ttft>[0-9.]+)s\s+"
    r"cost=(?P<cost>[0-9]+\.[0-9]{4})\s+c499=(?P<c499>\d+)$"
)


def _ts():
    return (dt.datetime.now() - dt.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")


def _row(**fields):
    row = {"t": _ts(), "effort": "high", "status": 200}
    row.update(fields)
    return row


def _run(rows, *flags):
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        usage = td / "usage.jsonl"
        usage.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        env = dict(os.environ)
        env["ORCA_LOCAL_PROFILE"] = str(td / "missing-profile.json")
        cmd = [
            sys.executable, "-B", str(SCRIPT),
            "--usage-path", str(usage),
            "--usage-archive-dir", str(td / "no-archive"),
            "--hours", "4", "--skip-orca", *flags,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30)
        return proc, cmd


def _model_lines(stdout):
    lines = stdout.splitlines()
    if "BY_MODEL_EFFORT_4H:" not in lines:
        return []
    out = []
    for line in lines[lines.index("BY_MODEL_EFFORT_4H:") + 1:]:
        if not line.startswith("- "):
            break
        out.append(line)
    return out


class TestCalibrateCanary(unittest.TestCase):
    def _strict(self, line):
        down = MODEL_LINE_RE.match(line)
        self.assertIsNotNone(down, f"downstream MODEL_LINE_RE failed: {line!r}")
        strict = STRICT_LINE_RE.match(line)
        self.assertIsNotNone(strict, f"old contract before cost changed: {line!r}")
        self.assertEqual(down.groupdict(), {k: strict.group(k) for k in down.groupdict()})
        return strict.groupdict()

    def test_same_model_bucket_and_499_separate(self):
        rows = (
            [_row(model="reasoning-model", served="reasoning-model-261118", status=200)
             for _ in range(100)]
            + [_row(model="reasoning-model", served=None, status=499) for _ in range(22)]
            + [_row(model="reasoning-model", served=None, status=502)]
        )
        proc, _ = _run(rows, "--verbose")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS=OK", proc.stdout)
        self.assertNotIn("STATUS=ALERT", proc.stdout)
        self.assertNotIn("ALERTS:", proc.stdout)
        lines = _model_lines(proc.stdout)
        self.assertEqual(len(lines), 1, proc.stdout)
        got = self._strict(lines[0])
        self.assertEqual(
            (got["model"], got["effort"], int(got["calls"]), int(got["err"]), int(got["c499"])),
            ("reasoning-model", "high", 123, 1, 22),
        )
        self.assertNotIn("reasoning-model-261118 [high]", proc.stdout)

    def test_connection_error_and_alert_denominator(self):
        rows = (
            [_row(model="reasoning-model", served="reasoning-model-261118", status=200)
             for _ in range(50)]
            + [_row(model="reasoning-model", served="reasoning-model-261118", status=502)
               for _ in range(3)]
            + [_row(model="reasoning-model", served="reasoning-model-261118", status=None,
                    error="connect refused")]
        )
        proc, _ = _run(rows, "--verbose")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS=ALERT", proc.stdout)
        got = self._strict(_model_lines(proc.stdout)[0])
        self.assertEqual((int(got["calls"]), int(got["err"]), int(got["c499"])), (54, 4, 0))
        self.assertIn("error rate over threshold: 7.4% (4/54, threshold >3.0%)", proc.stdout)

    def test_model_fallback_and_unknown(self):
        rows = [
            _row(model="", served="foo"),
            _row(served="foo"),
            _row(model="", served=""),
            _row(),
            _row(model=None, served=None),
        ]
        proc, _ = _run(rows, "--verbose")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = {}
        for line in _model_lines(proc.stdout):
            row = self._strict(line)
            got[(row["model"], row["effort"])] = (int(row["calls"]), int(row["err"]), int(row["c499"]))
        self.assertEqual(got, {("foo", "high"): (2, 0, 0), ("unknown", "high"): (3, 0, 0)})

    def test_non_verbose_silent_and_alert_contracts(self):
        ok_rows = [_row(model="reasoning-model", served="reasoning-model-261118") for _ in range(3)]
        proc, _ = _run(ok_rows)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "STATUS=OK\nNO_REPLY\n")
        alert_rows = (
            [_row(model="reasoning-model", served="reasoning-model-261118") for _ in range(50)]
            + [_row(model="reasoning-model", served="reasoning-model-261118", status=502)
               for _ in range(3)]
        )
        proc, _ = _run(alert_rows)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("STATUS=ALERT\n"))
        self.assertNotIn("NO_REPLY", proc.stdout)
        lines = _model_lines(proc.stdout)
        self.assertEqual(len(lines), 1)
        got = self._strict(lines[0])
        self.assertEqual((int(got["calls"]), int(got["err"]), int(got["c499"])), (53, 3, 0))


if __name__ == "__main__":
    unittest.main()
