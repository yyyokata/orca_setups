"""Smoke test for the daemon supervisor template env-file contract (isolated stub, no real daemon)."""

from __future__ import annotations

import shlex
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DAEMON = REPO_ROOT / "ops-scripts" / "orca-daemons-ensure.example.sh"
RELAY_ENV_EXAMPLE = REPO_ROOT / "relay" / ".env.example"


class DaemonEnsureEnvSmokeTest(unittest.TestCase):
    def run_template(self, env_text: str):
        with tempfile.TemporaryDirectory(prefix="daemon-ensure-env-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            relay_dir = root / "relay"
            relay_dir.mkdir()
            (relay_dir / "orca_relay.py").write_text("# stub relay entrypoint\n", encoding="utf-8")
            peer_env = root / "peer.env"
            peer_env.write_text(env_text, encoding="utf-8")
            peer_env.chmod(0o600)
            result_file = root / "stub-result.txt"
            stub = root / "stub-python"
            q_result = shlex.quote(str(result_file))
            stub.write_text(
                "#!/bin/sh\n"
                f"printf 'args=%s\\ntoken=%s\\n' \"$*\" \"${{ORCA_RELAY_TOKEN:-}}\" > {q_result}.tmp && mv {q_result}.tmp {q_result}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            pgrep_dir = root / "pgrep-bin"
            pgrep_dir.mkdir()
            pgrep_log = root / "pgrep.log"
            q_pgrep_log = shlex.quote(str(pgrep_log))
            pgrep_stub = pgrep_dir / "pgrep"
            pgrep_stub.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> {q_pgrep_log}\n"
                "exit 1\n",
                encoding="utf-8",
            )
            pgrep_stub.chmod(0o755)
            env = {
                "PATH": f"{pgrep_dir}:/usr/bin:/bin",
                "HOME": str(home),
                "ORCA_DAEMON_STATE_DIR": str(root / "state"),
                "ORCA_DAEMON_LOCK_FILE": str(root / "daemon.lock"),
                "ORCA_RELAY_DIR": str(relay_dir),
                "ORCA_RELAY_PEER_ENV_FILE": str(peer_env),
                "ORCA_PYTHON_BIN": str(stub),
                "ORCA_RELAY_SSH_HOST": "",
            }
            proc = subprocess.run([str(DAEMON)], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if result_file.exists() and result_file.read_text(encoding="utf-8").strip():
                    calls = pgrep_log.read_text(encoding="utf-8").splitlines() if pgrep_log.exists() else []
                    return result_file.read_text(encoding="utf-8"), calls
                time.sleep(0.05)
            ensure_log = root / "state" / "ensure.log"
            detail = ensure_log.read_text(encoding="utf-8") if ensure_log.exists() else "no ensure.log"
            self.fail(f"stub daemon was not launched: {detail}")

    def test_env_example_and_legacy_formats_reach_bridge_launch(self):
        example = RELAY_ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn("export ORCA_RELAY_TOKEN='<your-hub-token>'", example)
        cases = [
            ("relay_env_example", example, "<your-hub-token>"),
            ("legacy_bare", "ORCA_RELAY_TOKEN=legacy-token\n", "legacy-token"),
        ]
        for name, env_text, expected_token in cases:
            with self.subTest(name=name):
                output, pgrep_calls = self.run_template(env_text)
                self.assertEqual(pgrep_calls, [r"-f orca_relay\.py[[:space:]]+up"])
                lines = dict(line.split("=", 1) for line in output.splitlines())
                self.assertEqual(lines["token"], expected_token)
                self.assertTrue(lines["args"].endswith("orca_relay.py up --poll-interval 2.0"), lines["args"])


if __name__ == "__main__":
    unittest.main()
