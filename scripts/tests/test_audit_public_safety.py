import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "audit-public-safety.py"


class AuditSyntaxGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        shutil.copy2(SCRIPT, self.repo / "scripts" / "audit-public-safety.py")
        self.files = {
            "sample.py": "x = 1\n",
            "sample.json": '{"a": 1}\n',
            "sample.mjs": "export const x = 1;\n",
        }
        for name, text in self.files.items():
            (self.repo / name).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)

    def run_audit(self, env=None):
        return subprocess.run(
            [sys.executable, str(self.repo / "scripts" / "audit-public-safety.py"),
             "--skip-git-identity"],
            capture_output=True, text=True, env=env,
        )

    def test_tracked_files_pass_without_bytecode_pollution(self):
        proc = self.run_audit()
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("OK: public-safety audit passed", proc.stdout)
        self.assertIn("syntax_checked: py=2 json=1 mjs=1", proc.stdout)
        if shutil.which("node"):
            self.assertIn("mjs_unverified=0 (node=ok)", proc.stdout)
        else:
            self.assertIn("mjs_unverified=1 (node not found)", proc.stdout)
        self.assertEqual(list(self.repo.rglob("__pycache__")), [])
        self.assertEqual(list(self.repo.rglob("*.pyc")), [])

    def test_invalid_tracked_files_fail_with_file_and_line(self):
        cases = [
            ("sample.py", "x = 1\ndef broken(:\n    pass\n", "sample.py:2: [python-syntax]", False),
            ("sample.json", '{\n  "a": },\n', "sample.json:2: [json-syntax]", False),
            ("sample.mjs", "export const x = 1;\nconst y = ;\n", "sample.mjs:2: [mjs-syntax]", True),
        ]
        for name, broken, expected, needs_node in cases:
            with self.subTest(name=name):
                if needs_node and not shutil.which("node"):
                    continue  # missing-node behavior is covered by the next test
                (self.repo / name).write_text(broken, encoding="utf-8")
                try:
                    proc = self.run_audit()
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertIn(expected, proc.stdout)
                    self.assertEqual(list(self.repo.rglob("__pycache__")), [])
                finally:
                    (self.repo / name).write_text(self.files[name], encoding="utf-8")
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_missing_node_reports_mjs_unverified(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git not available")
        path = os.path.dirname(git)
        if shutil.which("node", path=path):
            self.skipTest("node shares PATH directory with git")
        proc = self.run_audit(env=dict(os.environ, PATH=path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("mjs_unverified=1 (node not found)", proc.stdout)


if __name__ == "__main__":
    unittest.main()
